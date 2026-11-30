"""Dust, partial-bid and rotation-inventory regressions. No exchange I/O."""
import threading
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_outcome_maker_exit import make_bot
from zeus.bots.worldcup import EXCHANGE_MIN_ORDER_USD, MarketSpec, MarketState
from zeus.outcome_rotation import OutcomeRotation
from zeus.process_control import OutcomeFunds
from zeus.safety import SafetyLatch, atomic_json


class DustAndPartialBidTests(unittest.TestCase):
    def state(self, position, bid=.50, ask=.5001):
        st = MarketState(MarketSpec('#101', 0, balance_coin='+101'),
                         position=position, available_position=position)
        st.update_bbo(bid, ask)
        return st

    def test_partial_bid_down_to_the_venue_minimum_keeps_volume(self):
        bot = make_bot(order_size_usd=70, max_position_usd=120)
        bot.available_usdc = 31.86
        st = self.state(40)
        plan = bot.bilateral_requests(st)
        self.assertIn(True, plan)
        value = plan[True]['sz'] * plan[True]['limit_px']
        self.assertGreaterEqual(value, EXCHANGE_MIN_ORDER_USD)
        self.assertLessEqual(value, 31.86 + 1e-9)
        self.assertEqual(plan[True]['order_type']['limit']['tif'], 'Alo')

    def test_draining_sale_below_the_venue_minimum_is_not_submitted(self):
        bot = make_bot(order_size_usd=70, max_position_usd=120)
        bot.rotation_requested = lambda: True
        st = self.state(10)  # about $5
        self.assertNotIn(False, bot.bilateral_requests(st))

    def test_draining_sale_above_the_venue_minimum_sells_the_lot(self):
        bot = make_bot(order_size_usd=70, max_position_usd=120)
        bot.rotation_requested = lambda: True
        st = self.state(40)  # about $20
        plan = bot.bilateral_requests(st)
        self.assertEqual(plan[False]['sz'], 40)
        self.assertEqual(plan[False]['limit_px'], st.ask)

    def test_regular_ask_takes_the_full_available_lot_only_to_avoid_dust(self):
        bot = make_bot(order_size_usd=30)
        self.assertEqual(bot.bilateral_requests(self.state(70))[False]['sz'], 70)
        self.assertEqual(bot.bilateral_requests(self.state(90))[False]['sz'], 59)
        held = self.state(85)
        held.available_position = 65
        self.assertEqual(bot.bilateral_requests(held)[False]['sz'], 65)

    def test_small_working_bid_keeps_one_sellable_lot_in_inventory(self):
        bot = make_bot(order_size_usd=60, max_position_usd=120)
        st = self.state(72, .85988, .85995)
        st.bid_oid, st.bid_quantity, st.quoted_bid = 42, 14, .85988
        normal = bot.bilateral_requests(st)
        self.assertEqual(normal[False]['sz'], 60)
        self.assertGreaterEqual((st.position - normal[False]['sz'])*st.ask, EXCHANGE_MIN_ORDER_USD)
        st.position = st.available_position = 12
        self.assertNotIn(False, bot.bilateral_requests(st))
        st.position = st.available_position = 23  # 11 further buys, three still resting
        st.bid_quantity = 3
        bot.rotation_requested = lambda: True
        drain = bot.bilateral_requests(st)
        self.assertNotIn(True, drain)
        self.assertEqual(drain[False]['sz'], 23)

    def test_expanded_ask_cannot_sell_tokens_from_outside_the_session(self):
        bot = self.draining_bot(None)
        bot.cfg.order_usd = 30
        bot.cfg.rotation_file = None
        bot.exchange = Mock()
        bot.can_send_action = Mock(return_value=True)
        bot.account_ready = Mock(return_value=True)
        bot._attributed_inventory = Mock(return_value=60)
        bot._parse_order_response = Mock()
        bot.place_bilateral(self.state(70))
        self.assertEqual(bot.exchange.order.call_args.kwargs['sz'], 60)

    def test_sellability_uses_fresh_executable_ask_not_bid_or_mark(self):
        bot = make_bot()
        st = self.state(20, .49, .50)
        self.assertIsNone(bot.residual_dust(st))
        st.update_bbo(.48, .49)
        self.assertIsNotNone(bot.residual_dust(st))
        st.last_book_ts -= 120
        st.book_received_at -= 120
        self.assertIsNone(bot.residual_dust(st))

    def test_residual_dust_is_bounded_by_notional_and_unknown_price(self):
        bot = make_bot()
        self.assertIsNotNone(bot.residual_dust(self.state(5)))
        self.assertIsNone(bot.residual_dust(self.state(40)))
        # 10 whole tokens at the maximum outcome price are still < $10.
        high = self.state(10, bid=.9999, ask=.99999)
        self.assertIsNotNone(bot.residual_dust(high))
        # Unknown book: only a conservative whole-lot bound is written off.
        unknown = MarketState(MarketSpec('#101', 0, balance_coin='+101'), position=5)
        self.assertIsNotNone(bot.residual_dust(unknown))
        unknown.position = 20
        self.assertIsNone(bot.residual_dust(unknown))

    def test_cleanup_suppresses_and_journals_only_unsellable_dust(self):
        bot = make_bot()
        bot.residual_dusts = {}
        bot.safety = SimpleNamespace(metadata={}, publish=Mock(return_value=True), exposure_started=True)
        st = self.state(5)
        bot.states = {'#101': st}
        bot._attributed_inventory = Mock(return_value=5.0)
        self.assertEqual(bot._suppress_dust([('#101', 5.0, [{'oid': 8}])]),
                         [('#101', 5.0, [{'oid': 8}])])
        bot._attributed_inventory.assert_not_called()
        rows = bot._suppress_dust([('#101', 5.0, [])])
        self.assertEqual(rows, [('#101', 0.0, [])])
        self.assertEqual(bot.safety.metadata['residual_dust']['#101']['qty'], 5)
        st.position = 40
        rows = bot._suppress_dust([('#101', 40.0, [])])
        self.assertEqual(rows, [('#101', 40.0, [])])
        self.assertEqual(bot.safety.metadata['residual_dust'], {})
        st.position = 5
        bot._attributed_inventory.return_value = 4
        self.assertEqual(bot._suppress_dust([('#101', 5.0, [])]), [('#101', 5.0, [])])

    def test_parallel_buyer_reads_balance_after_other_workers_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            spent = []
            first, second = make_bot(), make_bot()
            for i, bot in enumerate((first, second)):
                bot.funds = OutcomeFunds(folder, '0xabc', str(i))
                bot.running = True
                bot.safety = SafetyLatch(strict_maker_spot=True)
                bot.available_usdc = 25
                bot.account_ready = Mock(return_value=True)  # Both WS frames still show 25.

                def sync(force=False, *, worker=bot):
                    worker.available_usdc = 25 - sum(spent)
                    return force

                bot.sync_account = Mock(side_effect=sync)

            st = self.state(0)
            with first.funds.transaction():
                request = first._prepare_spot_request(st, {'is_buy': True})
                spent.append(request['sz'] * request['limit_px'])
            with second.funds.transaction():
                self.assertIsNone(second._prepare_spot_request(st, {'is_buy': True}))
            second.sync_account.assert_called_once_with(force=True)

    def test_accepted_partial_ask_keeps_touch_priority_across_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            drain = Path(folder) / 'drain.json'
            atomic_json(drain, {'reason': 'low executed $/min'})
            st = self.state(13, .74, .75)
            st.ask_oid, st.ask_quantity, st.quoted_ask = 42, 13, .75
            started = st.last_book_ts
            bot = self.draining_bot(drain)
            with patch('zeus.bots.worldcup.time.time', return_value=started):
                bot.place_bilateral(st)
            self.assertEqual(bot.safety.metadata['residual_ask_grace']['until'], started + 90)

            child = self.draining_bot(drain)
            child.safety.metadata.update(bot.safety.metadata)
            with patch('zeus.bots.worldcup.time.time', return_value=started + 89):
                st.update_bbo(.74, .75)
                child.place_bilateral(st)
            child.cancel_bilateral_side.assert_not_called()
            with patch('zeus.bots.worldcup.time.time', return_value=started + 200):
                child.place_bilateral(st)  # stale book cannot authorize a cancel
            child.cancel_bilateral_side.assert_not_called()
            with patch('zeus.bots.worldcup.time.time', return_value=started + 201):
                st.update_bbo(.74, .77)
                child.place_bilateral(st)
            child.cancel_bilateral_side.assert_not_called()
            with patch('zeus.bots.worldcup.time.time', return_value=started + 202):
                st.update_bbo(.74, .75)
                child.place_bilateral(st)
            child.cancel_bilateral_side.assert_not_called()
            with patch('zeus.bots.worldcup.time.time', return_value=started + 301):
                st.update_bbo(.74, .75)
                child.place_bilateral(st)
            child.cancel_bilateral_side.assert_called_once_with(st, False, 'residual below maker minimum')

    def test_off_touch_partial_ask_can_be_released_after_original_grace(self):
        with tempfile.TemporaryDirectory() as folder:
            drain = Path(folder) / 'drain.json'
            atomic_json(drain, {'reason': 'low executed $/min'})
            bot = self.draining_bot(drain)
            st = self.state(5, .8199, .8200)
            st.ask_oid, st.ask_quantity, st.quoted_ask = 42, 5, .82031
            started = st.last_book_ts
            with patch('zeus.bots.worldcup.time.time', return_value=started):
                bot.place_bilateral(st)
            bot.cancel_bilateral_side.assert_not_called()
            with patch('zeus.bots.worldcup.time.time', return_value=started + 91):
                st.update_bbo(.8199, .8200)
                bot.place_bilateral(st)
            bot.cancel_bilateral_side.assert_called_once_with(st, False, 'residual below maker minimum')

    @staticmethod
    def draining_bot(drain):
        bot = make_bot()
        bot.cfg.rotation_file = str(drain)
        bot.running = True
        bot.safety = SafetyLatch(strict_maker_spot=True)
        bot.safety.phase = 'running'
        bot.cancel_bilateral_side = Mock()
        return bot

    def test_dust_cap_pauses_new_markets_but_keeps_exits(self):
        bot = make_bot(order_size_usd=70, max_position_usd=120)
        bot.dust_positions = 7
        bot.dust_coins = {'+101'}
        bot.dust_usd = 21.0
        bot.dust_usd_by_coin = {'+101': 3.0}
        st = self.state(40)
        plan = bot.bilateral_requests(st)
        self.assertNotIn(True, plan)
        self.assertIn(False, plan)
        self.assertIn('positions', st.last_action)

    def test_dust_cap_allows_topping_up_the_current_market(self):
        bot = make_bot(order_size_usd=70, max_position_usd=120)
        bot.dust_positions = 6
        bot.dust_coins = {'+101'}
        bot.dust_usd = 18.0
        bot.dust_usd_by_coin = {'+101': 3.0}
        plan = bot.bilateral_requests(self.state(5))
        self.assertIn(True, plan)

    def test_account_snapshot_counts_unsellable_outcome_balances(self):
        bot = make_bot()
        bot.states = {}
        bot.safety = SimpleNamespace(account_known=False)
        spot = {"balances": [
            {"coin": "USDC", "total": "100", "hold": "0"},
            {"coin": "+101", "total": "5", "hold": "0", "entryNtl": "3"},
            {"coin": "+102", "total": "9", "hold": "0", "entryNtl": "4"},
            {"coin": "+103", "total": "10", "hold": "0", "entryNtl": "9"},
            {"coin": "+104", "total": "57", "hold": "0", "entryNtl": "35"},
        ]}
        self.assertTrue(bot._apply_account_snapshot(spot, [], source="rest"))
        self.assertEqual(bot.dust_positions, 3)
        self.assertEqual(bot.dust_coins, {'+101', '+102', '+103'})
        self.assertAlmostEqual(bot.dust_usd, 16.0)


class RotationInventoryDustTests(unittest.TestCase):
    def test_only_unsellable_dust_allows_rotation(self):
        base = dict(position_known=True, position_usd=2.0, position_qty=5,
                    unsellable_qty=5, book_price_known=True)
        self.assertEqual(OutcomeRotation.rotation_inventory_reason(base), '')
        sellable = dict(base, position_usd=20.0, position_qty=40, unsellable_qty=0)
        self.assertIn('différée', OutcomeRotation.rotation_inventory_reason(sellable))
        self.assertIn('différée', OutcomeRotation.rotation_inventory_reason(
            dict(sellable, position_usd=9.8)))

    def test_missing_mark_defers_instead_of_rotating_with_inventory(self):
        current = dict(position_known=True, position_usd=0.0,
                       position_qty=40, unsellable_qty=0, book_price_known=False)
        self.assertIn('prix', OutcomeRotation.rotation_inventory_reason(current))

    def test_inventory_reason_ages_after_five_minutes(self):
        group = {}
        now = 1000.0
        first = OutcomeRotation._inventory_message(
            group, "Rotation différée: vente de l'inventaire en cours", now)
        self.assertNotIn('min', first)
        later = OutcomeRotation._inventory_message(
            group, "Rotation différée: vente de l'inventaire en cours", now + 360)
        self.assertIn('6 min', later)


class DustRotationCompletionTests(unittest.TestCase):
    def test_dust_only_inventory_can_finish_the_rotation(self):
        bot = make_bot()
        bot.rotation_requested = lambda: True
        bot.running = True
        bot.safety = SimpleNamespace(lock=threading.RLock(), phase='running')
        bot.states = {'#101': DustAndPartialBidTests().state(5)}
        bot.sync_account = Mock(return_value=True)
        bot._cleanup_snapshot = Mock(return_value=[('#101', 0.0, [])])
        bot.request_stop = Mock()
        bot.finish_rotation_if_flat()
        bot.request_stop.assert_called_once()
        self.assertIn('dust', bot.status)
        bot.request_stop.reset_mock()
        bot._cleanup_snapshot.return_value = [('#101', 0.0, [{'oid': 7}])]
        bot.finish_rotation_if_flat()
        bot.request_stop.assert_not_called()


class FlatVerificationDustTests(unittest.TestCase):
    def test_only_journaled_unsellable_dust_passes_flat_verification(self):
        from zeus.server import BotManager
        manager = SimpleNamespace(account_context=None)
        record = {'account_kind': 'outcome', 'account': '0xabc', 'symbols': ['#101'],
                  'pending_cloids': [], 'residual_dust': {
                      '#101': {'qty': 5, 'notional': 2.0}}}
        with patch.dict('os.environ', {'WALLET_ADDRESS_OUTCOME': '0xabc'}), \
                patch('zeus.server.account_snapshot', return_value=[('#101', 5.0, [])]), \
                patch('hyperliquid.info.Info'):
            BotManager._verify_session_flat(manager, record)
        with patch.dict('os.environ', {'WALLET_ADDRESS_OUTCOME': '0xabc'}), \
                patch('zeus.server.account_snapshot', return_value=[('#101', 40.0, [])]), \
                patch('hyperliquid.info.Info'):
            with self.assertRaises(RuntimeError):
                BotManager._verify_session_flat(manager, record)

    def test_recorded_dust_is_rechecked_at_the_current_maker_price(self):
        from zeus.outcome_stop import OutcomeResidualSellable
        from zeus.server import BotManager
        manager = SimpleNamespace(account_context=SimpleNamespace(account='0xabc'))
        record = {'account_kind': 'outcome', 'account': '0xabc', 'symbols': ['#101'],
                  'residual_dust': {'#101': {'qty': 20, 'notional': 9.8}}}
        with patch('zeus.server.account_snapshot', return_value=[('#101', 20, [])]), \
                patch('hyperliquid.info.Info') as info:
            book = info.return_value.post
            book.return_value = {'levels': [[{'px': '.48'}], [{'px': '.49'}]]}
            BotManager._verify_session_flat(manager, record)
            book.return_value = {'levels': [[{'px': '.49'}], [{'px': '.50'}]]}
            with self.assertRaises(OutcomeResidualSellable):
                BotManager._verify_session_flat(manager, record)


if __name__ == '__main__':
    unittest.main()
