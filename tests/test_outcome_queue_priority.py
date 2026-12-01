"""Keep resting OIDs through book flicker and signing waits; fake exchange only."""
from contextlib import contextmanager
from itertools import count
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_outcome_maker_exit import make_bot
from zeus.bots.worldcup import MarketSpec, MarketState
from zeus.safety import SafetyLatch, SubmissionSkipped
from zeus.signing import SigningCoordinator


ACK = {'status': 'ok', 'response': {'data': {'statuses': ['success']}}}


class QueuePriorityTests(unittest.TestCase):
    def fixture(self, *, buy=False):
        bot = make_bot(order_size_usd=70, max_position_usd=120)
        bot.available_usdc, bot.account_revision, bot.running = 31.86, 0, True
        bot._quote_cancel_local = threading.local()
        bot.safety = SafetyLatch(strict_maker_spot=True)
        bot.safety.phase = 'running'
        bot.can_send_action = Mock(return_value=True)
        bot._pause_execution = Mock()
        raw = SimpleNamespace(bulk_cancel=Mock(return_value=ACK), order=Mock())
        bot.exchange = bot._queue_checked_exchange(raw)
        st = MarketState(MarketSpec('#101', 0, balance_coin='+101'))
        now = time.time()
        if buy:
            st.update_bbo(.69879, .69889)
            st.bid_oid, st.quoted_bid, st.bid_quantity, st.bid_order_ts = 123, .69879, 100, now-48
        else:
            st.update_bbo(.69869, .69879)
            st.position, st.available_position = 100, 0
            st.ask_oid, st.quoted_ask, st.ask_quantity, st.ask_order_ts = 123, .69879, 100, now-48
        bot.states = {'#101': st}
        # Start the simulated clock at the accepted book publication. On a
        # high-resolution clock update_bbo() occurs after the earlier `now`;
        # rewinding there would correctly reject the next mocked book as old.
        return bot, st, raw, st.last_book_ts

    def test_unchanged_bid_and_ask_keep_original_oid_and_age_with_low_free_cash(self):
        for buy in (True, False):
            with self.subTest(buy=buy):
                bot, st, raw, now = self.fixture(buy=buy)
                side = 'bid' if buy else 'ask'
                old_age = getattr(st, side+'_order_ts')
                for _ in range(20):
                    bot.place_bilateral(st)
                raw.bulk_cancel.assert_not_called()
                raw.order.assert_not_called()
                self.assertEqual(getattr(st, side+'_oid'), 123)
                self.assertEqual(getattr(st, side+'_order_ts'), old_age)
                self.assertEqual(bot.stats.cancels_sent, 0)

    def test_brief_price_move_then_return_never_requeues(self):
        bot, st, raw, now = self.fixture()
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            st.update_bbo(.69868, .69878)
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now+.1):
            st.update_bbo(.69869, .69879)
            bot.place_bilateral(st)
        self.assertEqual(st.ask_oid, 123)
        self.assertEqual(st.pending_reprices, {})
        raw.bulk_cancel.assert_not_called()

    def test_schalke_ask_far_from_touch_requires_a_stable_replacement(self):
        bot, st, raw, _ = self.fixture()
        st.position, st.available_position, st.ask_quantity = 14, 0, 14
        st.quoted_ask, st.ask_order_ts = .80651, time.time()
        st.update_bbo(.80491, .80492)
        now = st.last_book_ts
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now + 2.1):
            st.update_bbo(.80491, .80492)
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once_with([{'coin': '#101', 'oid': 123}])
        self.assertAlmostEqual(st.last_cancel['target_price'], .80492)

    def test_rounded_nominal_bid_rejoins_best_bid_after_confirmation(self):
        bot, st, raw, _ = self.fixture(buy=True)
        bot.cfg.order_usd = bot.cfg.min_order_usd = 60
        st.quoted_bid, st.bid_quantity, st.bid_order_ts = .83596, 71, time.time()
        st.update_bbo(.83598, .83600)
        now = st.last_book_ts
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now + 2.1):
            st.update_bbo(.83598, .83600)
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once_with([{'coin': '#101', 'oid': 123}])
        self.assertEqual(st.last_cancel['target_price'], .83598)
        bot.available_usdc = 60
        bot._ready_to_submit_spot = Mock(return_value=True)
        bot._parse_order_response = Mock()
        with patch('zeus.bots.worldcup.time.time', return_value=now + 2.5):
            bot.place_bilateral(st)
        self.assertEqual(raw.order.call_args.kwargs['limit_px'], .83598)
        self.assertEqual(raw.order.call_args.kwargs['sz'], 71)
        self.assertEqual(raw.order.call_args.kwargs['order_type']['limit']['tif'], 'Alo')

    def test_bid_remainder_rejoins_touch_when_replacement_can_be_funded(self):
        bot, st, _, _ = self.fixture(buy=True)
        st.bid_quantity = 5
        st.update_bbo(.69880, .69890)
        bot.available_usdc = 0
        self.assertEqual(bot.bilateral_requests(st)[True]['limit_px'], .69879)
        bot.available_usdc = 20
        self.assertEqual(bot.bilateral_requests(st)[True]['limit_px'], .69880)

    def test_auto_cancels_and_reconciles_bid_before_posting_last_ask(self):
        bot, st, raw, now = self.fixture(buy=True)
        bot.cfg.auto_group_id = "auto-test"
        st.position = st.available_position = 60
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once_with([{'coin': '#101', 'oid': 123}])
        self.assertTrue(st.reconcile_required)
        with patch('zeus.bots.worldcup.time.time', return_value=now+.5):
            bot.place_bilateral(st)
        raw.order.assert_not_called()
        # The account shows two tokens filled before the bid was canceled.
        st.position = st.available_position = 62
        st.reconcile_required = False
        bot._ready_to_submit_spot = Mock(return_value=True)
        bot._parse_order_response = Mock()
        with patch('zeus.bots.worldcup.time.time', return_value=now+.6):
            bot.place_bilateral(st)
        self.assertFalse(raw.order.call_args.kwargs['is_buy'])
        self.assertEqual(raw.order.call_args.kwargs['sz'], 62)

    def test_auto_keeps_ask_priority_and_allows_bid_when_the_remaining_lot_is_sellable(self):
        bot, st, raw, _ = self.fixture()
        bot.cfg.auto_group_id = "auto-test"
        bot.cfg.two_sided = True
        bot._ready_to_submit_spot = Mock(return_value=True)
        bot._parse_order_response = Mock()
        bot.place_bilateral(st)
        raw.order.assert_not_called()
        raw.bulk_cancel.assert_not_called()
        with self.assertRaises(SubmissionSkipped):
            bot.exchange.order(name='#101', is_buy=True, sz=40, limit_px=.69869,
                               order_type={'limit': {'tif': 'Alo'}}, reduce_only=False)
        st.position, st.available_position = 120, 20
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertTrue(raw.order.call_args.kwargs['is_buy'])

    def test_coventry_requote_does_not_open_a_bid_with_the_last_sale_still_reserved(self):
        bot, st, raw, _ = self.fixture()
        bot.cfg.auto_group_id = "auto-test"
        bot.cfg.two_sided = True
        st.ask_oid = None
        st.position, st.available_position = 21, 0
        st.update_bbo(.72754, .72755)
        bot._ready_to_submit_spot = Mock(return_value=True)
        bot._parse_order_response = Mock()
        bot.place_bilateral(st)
        raw.order.assert_not_called()
        with self.assertRaises(SubmissionSkipped):
            bot.exchange.order(name='#101', is_buy=True, sz=82, limit_px=.72754,
                               order_type={'limit': {'tif': 'Alo'}}, reduce_only=False)
        st.available_position = 21
        bot.place_bilateral(st)
        raw.order.assert_called_once()
        self.assertFalse(raw.order.call_args.kwargs['is_buy'])
        self.assertEqual(raw.order.call_args.kwargs['sz'], 21)
        self.assertEqual(raw.order.call_args.kwargs['limit_px'], .72755)

    def test_auto_keeps_live_bid_if_the_working_partial_ask_leaves_a_sellable_lot(self):
        bot, st, raw, now = self.fixture()
        bot.cfg.auto_group_id = "auto-test"
        st.position, st.available_position, st.ask_quantity = 100, 20, 80
        st.bid_oid, st.quoted_bid, st.bid_quantity, st.bid_order_ts = 456, .69869, 35, now
        self.assertEqual(bot.bilateral_requests(st)[False]['sz'], 100)
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.bid_oid, 456)

    def test_ask_remainder_rejoins_touch_when_new_inventory_is_sellable(self):
        bot, st, raw, _ = self.fixture()
        st.position = st.ask_quantity = 10
        st.ask_order_ts = time.time()
        st.update_bbo(.69868, .69878)
        self.assertEqual(bot.bilateral_requests(st)[False]['limit_px'], .69879)
        st.position, st.available_position = 20, 10
        now = st.last_book_ts
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now + 2.1):
            st.update_bbo(.69868, .69878)
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once_with([{'coin': '#101', 'oid': 123}])
        self.assertEqual(st.last_cancel['target_price'], .69878)

    def test_new_maker_order_uses_touch_after_signing_wait(self):
        bot, st, raw, _ = self.fixture()
        st.update_bbo(.80491, .80651)
        stale_order = dict(name='#101', is_buy=False, sz=14, limit_px=.80651,
                           order_type={'limit': {'tif': 'Alo'}}, reduce_only=False)
        with tempfile.TemporaryDirectory() as root:
            signer = SigningCoordinator(root, 'offline-test-wallet')
            @contextmanager
            def changed_book():
                st.update_bbo(.80491, .80492)
                yield
            raw.order.return_value = {'status': 'ok', 'response': {'data': {'statuses': [{'resting': {'oid': 124}}]}}}
            exchange = bot.safety.wrap(signer.wrap(bot._queue_checked_exchange(raw)))
            with patch.object(signer, 'transaction', side_effect=changed_book):
                with self.assertRaises(SubmissionSkipped):
                    exchange.order(**stale_order)
                self.assertFalse(bot.safety.pending_cloids)
                raw.order.assert_not_called()
                exchange.order(**{**stale_order, 'limit_px': .80492})
        raw.order.assert_called_once()

    def test_one_sided_bbo_invalidates_previous_touch_until_new_book(self):
        bot, st, raw, _ = self.fixture()
        st.book_bids, st.book_asks = [(.69869, 10)], [(.69879, 10)]
        stamp = int(st.last_book_ts * 1000) + 1
        bot.on_bbo({'coin': '#101', 'time': stamp, 'bbo': [{'px': '.69869'}, None]})
        self.assertFalse(st.has_bbo)
        self.assertFalse(st.book_asks)
        self.assertFalse(st.update_bbo(.69869, .69879, stamp-1))
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        raw.order.assert_not_called()

    def test_washington_exact_l2_wins_over_conflicting_bbo_at_same_exchange_time(self):
        for level_first in (False, True):
            with self.subTest(level_first=level_first):
                bot, st, _, _ = self.fixture()
                bot.wake = threading.Event()
                stamp = int(st.last_book_ts * 1000) + 10
                l2 = {'coin': '#101', 'time': stamp, 'levels': [
                    [{'px': '0.70110', 'sz': '382'}],
                    [{'px': '0.70137', 'sz': '34'}],
                ]}
                bbo = {'coin': '#101', 'time': stamp,
                       'bbo': [{'px': '0.70109'}, {'px': '0.70210'}]}
                if level_first:
                    bot.on_l2_book(l2)
                    bot.on_bbo(bbo)
                else:
                    bot.on_bbo(bbo)
                    bot.on_l2_book(l2)
                self.assertEqual(st.book_source, 'l2')
                self.assertEqual(bot.maker_quote_px(st, True), .70110)
                self.assertEqual(bot.maker_quote_px(st, False), .70137)
                bot.on_bbo({**bbo, 'time': stamp+1})
                self.assertEqual(st.book_source, 'ws')
                self.assertEqual(bot.maker_quote_px(st, False), .70210)

    def test_sustained_price_change_reprices_once_after_confirmation(self):
        # Exercise Linux-like submillisecond clock steps on every platform.
        clock = count(time.time(), .0001)
        with patch('zeus.bots.worldcup.time.time', side_effect=clock.__next__):
            bot, st, raw, now = self.fixture()
        bot.cfg.maker_reprice_min_bps = 0.0  # exercise confirmation, not the freeze
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            st.update_bbo(.69868, .69878)
            bot.place_bilateral(st)
        with patch('zeus.bots.worldcup.time.time', return_value=now+.1):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now+2.1):
            st.update_bbo(.69868, .69878)
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once_with([{'coin': '#101', 'oid': 123}])
        self.assertIsNone(st.ask_oid)
        # A successful cancel is authoritative: no long REST reconcile gate is
        # needed, only the short pending window while WS balances catch up.
        self.assertFalse(st.reconcile_required)
        self.assertGreater(st.pending_until, now)
        self.assertEqual(st.last_cancel['price'], .69879)
        self.assertEqual(st.last_cancel['target_price'], .69878)
        bot.place_bilateral(st)
        self.assertEqual(raw.bulk_cancel.call_count, 1)
        raw.order.assert_not_called()  # pending window blocks the resubmission

    def test_old_plan_cannot_cancel_when_latest_book_already_matches_quote(self):
        bot, st, raw, now = self.fixture()
        bot.cfg.maker_reprice_min_bps = 0.0  # exercise the late recheck, not the freeze
        st.update_bbo(.69868, .69878)
        st.pending_reprices['ask'] = (123, .69878, now-3)
        real_plan = bot.bilateral_requests
        def flickering_plan(state):
            request = real_plan(state)
            state.update_bbo(.69869, .69879)
            return request
        with patch.object(bot, 'bilateral_requests', side_effect=flickering_plan):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.ask_oid, 123)
        self.assertEqual(bot.stats.cancels_sent, 0)
        self.assertEqual(st.cancel_retry_until, 0)
        self.assertEqual(bot.safety.phase, 'running')

    def test_book_is_rechecked_after_real_signing_wrapper_acquires_its_lock(self):
        bot, st, raw, now = self.fixture()
        st.update_bbo(.69868, .69878)
        st.pending_reprices['ask'] = (123, .69878, now-3)
        with tempfile.TemporaryDirectory() as root:
            signer = SigningCoordinator(root, 'offline-test-wallet')
            @contextmanager
            def delayed_lock():
                st.update_bbo(.69869, .69879)
                yield
            # Same wrapper order as production: safety -> signing -> final gate -> SDK.
            bot.exchange = bot.safety.wrap(signer.wrap(bot._queue_checked_exchange(raw)),
                                           on_error=bot._pause_execution)
            with patch.object(signer, 'transaction', side_effect=delayed_lock):
                bot.cancel_bilateral_side(st, False, 'requote', target_px=.69878)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.ask_oid, 123)
        self.assertEqual(bot.stats.requotes_skipped, 1)
        self.assertEqual(bot.safety.phase, 'running')
        bot._pause_execution.assert_not_called()
        self.assertFalse(bot.safety.pending_cloids)

    def test_disappearing_replacement_during_signing_keeps_the_resting_bid(self):
        for unavailable in ("wide spread", "locked book", "no funds", "no confirmation"):
            with self.subTest(unavailable=unavailable):
                bot, st, raw, now = self.fixture(buy=True)
                st.update_bbo(.69880, .69890)
                st.pending_reprices['bid'] = (123, .69880, now-3)
                with tempfile.TemporaryDirectory() as root:
                    signer = SigningCoordinator(root, 'offline-test-wallet')

                    @contextmanager
                    def delayed_lock():
                        if unavailable == "wide spread":
                            st.update_bbo(.69880, .72000)
                        elif unavailable == "locked book":
                            st.update_bbo(.69880, .69880)
                        elif unavailable == "no funds":
                            st.position = 160
                        else:
                            st.update_bbo(.69879, .69890)
                            st.update_bbo(.69880, .69890)
                        yield

                    bot.exchange = bot.safety.wrap(signer.wrap(bot._queue_checked_exchange(raw)))
                    with patch.object(signer, 'transaction', side_effect=delayed_lock):
                        bot.cancel_bilateral_side(st, True, 'requote', target_px=.69880)
                raw.bulk_cancel.assert_not_called()
                self.assertEqual(st.bid_oid, 123)
                self.assertEqual(bot.stats.requotes_skipped, 1)

    def test_liverpool_book_return_does_not_restart_the_bid_queue(self):
        bot, st, raw, _ = self.fixture(buy=True)
        st.quoted_bid, st.bid_quantity = .83725, 71
        st.update_bbo(.83726, .83736)
        now = st.last_book_ts
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            bot.place_bilateral(st)
        with patch('zeus.bots.worldcup.time.time', return_value=now+1.9):
            st.update_bbo(.83725, .83736)
            st.update_bbo(.83726, .83736)
        with patch('zeus.bots.worldcup.time.time', return_value=now+2.1):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.bid_oid, 123)

    def test_post_cancel_return_to_same_price_waits_but_new_price_can_quote(self):
        bot, st, raw, now = self.fixture(buy=True)
        st.update_bbo(.69880, .69890)
        st.pending_reprices['bid'] = (123, .69880, now-3)
        bot.cancel_bilateral_side(st, True, 'requote', target_px=.69880)
        raw.bulk_cancel.assert_called_once()
        expires = st.same_price_rearm['bid'][1]
        bot.available_usdc = 70
        bot._ready_to_submit_spot = Mock(return_value=True)
        bot._parse_order_response = Mock()
        with patch('zeus.bots.worldcup.time.time', return_value=expires-1):
            st.update_bbo(.69879, .69890)
            bot.place_bilateral(st)
        raw.order.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=expires-.5):
            st.update_bbo(.69880, .69890)
            bot.place_bilateral(st)
        self.assertEqual(raw.order.call_args.kwargs['limit_px'], .69880)

    def test_manual_exit_and_inventory_limit_do_not_wait_for_price_confirmation(self):
        bot, st, raw, now = self.fixture()
        st.ask_order_ts = now-.01
        st.update_bbo(.69840, .69850)  # >3 bps exit-ask move
        bot.exit_reason = 'Manual stop: maker exit'
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once()
        self.assertEqual(st.last_cancel['reason'], 'drain')
        bot, st, raw, now = self.fixture(buy=True)
        st.bid_order_ts, st.position = now-.01, 160
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once()
        self.assertEqual(st.last_cancel['reason'], 'limit')

    def test_stale_book_keeps_the_resting_exit_quote(self):
        bot, st, raw, now = self.fixture()
        st.last_book_ts = now-5
        st.book_received_at = now-5
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.ask_oid, 123)
        self.assertIn('stale feed', st.last_action)

    def test_transient_empty_plan_keeps_the_resting_ask(self):
        bot, st, raw, now = self.fixture()
        with patch.object(bot, 'bilateral_requests', return_value={}):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.ask_oid, 123)
        self.assertEqual(bot.stats.cancels_sent, 0)

    def test_transient_empty_plan_keeps_the_resting_bid(self):
        bot, st, raw, now = self.fixture(buy=True)
        with patch.object(bot, 'bilateral_requests', return_value={}):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        raw.order.assert_not_called()
        self.assertEqual(st.bid_oid, 123)
        self.assertIn('keep bid', st.last_action)

    def test_wide_auto_spread_keeps_the_resting_bid_but_blocks_new_bids(self):
        bot, st, raw, now = self.fixture(buy=True)
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            st.update_bbo(.69879, .70000)  # 17.3 bps > 10 bps Auto entry gate
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        raw.order.assert_not_called()
        self.assertEqual(st.bid_oid, 123)
        self.assertEqual(st.quoted_bid, .69879)
        self.assertIn('keep bid', st.last_action)

    def test_configured_band_can_hold_a_one_tick_move(self):
        for buy in (True, False):
            with self.subTest(buy=buy):
                bot, st, raw, now = self.fixture(buy=buy)
                bot.cfg.maker_reprice_min_bps = 1.0
                with patch('zeus.bots.worldcup.time.time', return_value=now):
                    if buy:
                        st.update_bbo(.69880, .69890)
                    else:
                        st.update_bbo(.69868, .69878)
                    bot.place_bilateral(st)
                with patch('zeus.bots.worldcup.time.time', return_value=now+.3):
                    bot.place_bilateral(st)
                raw.bulk_cancel.assert_not_called()
                self.assertEqual(st.bid_oid if buy else st.ask_oid, 123)
                self.assertEqual(st.pending_reprices, {})

    def test_empty_plan_during_a_rotation_still_cancels_the_bid(self):
        bot, st, raw, now = self.fixture(buy=True)
        bot.exit_reason = 'low executed $/min'
        with patch.object(bot, 'bilateral_requests', return_value={}):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once_with([{'coin': '#101', 'oid': 123}])
        self.assertEqual(st.last_cancel['reason'], 'drain')

    def test_low_fill_rotation_keeps_a_fresh_ask_during_a_flicker(self):
        bot, st, raw, now = self.fixture()
        bot.exit_reason = 'low executed $/min'
        st.ask_order_ts = now-0.5
        st.update_bbo(.69868, .69878)
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.ask_oid, 123)

    def test_low_fill_rotation_confirms_a_better_ask_before_canceling(self):
        bot, st, raw, now = self.fixture()
        bot.exit_reason = 'low executed $/min'
        bot.cfg.maker_drain_reprice_min_bps = 0.0  # exercise confirmation, not the freeze
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            st.update_bbo(.69868, .69878)
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now+.1):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now+.3):
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=now+2.1):
            st.update_bbo(.69868, .69878)
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_called_once()
        self.assertEqual(st.last_cancel['reason'], 'drain')
        self.assertIn('ask', st.same_price_rearm)

    def test_low_fill_rotation_only_reopens_at_a_stable_price(self):
        bot, st, raw, now = self.fixture()
        bot.exit_reason = 'low executed $/min'
        for elapsed, ask in ((0, .69878), (.3, .69878), (.5, .69879),
                             (.7, .69877), (1.0, .69877), (1.1, .69879)):
            with patch('zeus.bots.worldcup.time.time', return_value=now+elapsed):
                st.update_bbo(.69868, ask)
                bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        self.assertEqual(st.ask_oid, 123)

    def test_low_fill_drain_waits_before_reopening_at_the_canceled_ask_price(self):
        bot, st, raw, now = self.fixture()
        bot.exit_reason = 'low executed $/min'
        st.update_bbo(.69868, .69878)
        st.pending_reprices['ask'] = (123, .69878, now-3)
        bot.cancel_bilateral_side(st, False, 'drain', target_px=.69878)
        st.available_position = 100
        bot._ready_to_submit_spot = Mock(return_value=True)
        bot._parse_order_response = Mock()
        expires = st.same_price_rearm['ask'][1]
        with patch('zeus.bots.worldcup.time.time', return_value=expires-1):
            st.update_bbo(.69869, .69879)
            bot.place_bilateral(st)
        raw.order.assert_not_called()
        with patch('zeus.bots.worldcup.time.time', return_value=expires-.5):
            bot.exit_reason = 'Manual stop: maker exit'
            bot.place_bilateral(st)
        raw.order.assert_called_once()
        self.assertEqual(raw.order.call_args.kwargs['limit_px'], .69879)

    def test_low_fill_rotation_freezes_the_ask_inside_the_configured_band(self):
        bot, st, raw, now = self.fixture()
        bot.exit_reason = 'low executed $/min'
        bot.cfg.maker_drain_reprice_min_bps = 3.0
        st.ask_order_ts = now - 48
        with patch('zeus.bots.worldcup.time.time', return_value=now):
            st.update_bbo(.69868, .69875)  # 0.57 bps below the resting ask
            bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()
        raw.order.assert_not_called()
        self.assertEqual(st.ask_oid, 123)
        self.assertEqual(bot.stats.cancels_sent, 0)

    def test_drain_reprice_tolerance_is_bounded(self):
        bot, st, raw, now = self.fixture()
        request = {'limit_px': .69875}
        self.assertTrue(bot._resting_at_target(st, False, request, 1.0))
        self.assertFalse(bot._resting_at_target(st, False, request, 0.1))

    def update(self, st, *, oid=123, size='100', timestamp=None):
        return {'data': [{'status': 'open', 'order': {'coin': '#101', 'side': 'B',
            'oid': oid, 'limitPx': '.69879', 'sz': size,
            'timestamp': timestamp or int(time.time()*1000)}}]}

    def test_websocket_open_carries_funded_quantity_and_preserves_order_age(self):
        bot, st, raw, now = self.fixture(buy=True)
        st.bid_oid, st.bid_quantity, st.bid_order_ts = None, 0, 0
        original = int((now-48)*1000)
        event = self.update(st, timestamp=original)
        bot.on_order_updates(event)
        self.assertEqual(st.bid_quantity, 100)
        self.assertAlmostEqual(st.bid_order_ts, original/1000)
        self.assertTrue(st.reconcile_required)
        st.reconcile_required = False  # fresh balances/orders have been confirmed
        bot.on_order_updates(self.update(st, timestamp=int(now*1000)))
        self.assertAlmostEqual(st.bid_order_ts, original/1000)
        bot.place_bilateral(st)
        raw.bulk_cancel.assert_not_called()

    def test_incomplete_or_delayed_websocket_event_never_replaces_current_order(self):
        for changes in ({'size': None}, {'oid': 99}, {'size': '110'}):
            with self.subTest(changes=changes):
                bot, st, raw, now = self.fixture(buy=True)
                age = st.bid_order_ts
                bot.on_order_updates(self.update(st, **changes))
                self.assertEqual(st.bid_oid, 123)
                self.assertEqual(st.bid_quantity, 100)
                self.assertEqual(st.bid_order_ts, age)
                self.assertTrue(st.reconcile_required)
                bot.place_bilateral(st)
                raw.bulk_cancel.assert_not_called()

    def test_account_refresh_retains_oid_queue_age_and_held_cash_credit(self):
        bot, st, raw, now = self.fixture(buy=True)
        age = st.bid_order_ts
        bot.cfg.account_address = 'offline-test-account'
        bot.info = SimpleNamespace(
            spot_user_state=Mock(return_value={'balances': [{'coin': 'USDC',
                'total': '101.739', 'hold': '69.879'}]}),
            open_orders=Mock(return_value=[{'coin': '#101', 'oid': 123, 'side': 'B',
                                           'limitPx': '.69879', 'sz': '100'}]))
        for _ in range(5):
            self.assertTrue(bot.sync_account())
            bot.place_bilateral(st)
        self.assertEqual(st.bid_oid, 123)
        self.assertEqual(st.bid_order_ts, age)
        raw.bulk_cancel.assert_not_called()
        raw.order.assert_not_called()
